"""End-to-end Phase 2 verification against real MMD4Unity (in-memory edits only)."""
from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

from benchmark import read, send, tree_rss_mib

LAUNCHER = Path(__file__).resolve().with_name("winc-unity-csharp-lsp")


class LspClient:
    def __init__(self, root: Path, mode: str, *, snippets=False) -> None:
        self.snippets = snippets
        self.root = root.resolve()
        env = dict(os.environ, WINC_UNITY_LSP_MODE=mode)
        self.start = time.monotonic()
        self.proc = subprocess.Popen(
            [str(LAUNCHER)],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        )
        self._seq = itertools.count(1)

    def __enter__(self) -> "LspClient":
        self.call(
            "initialize",
            rootUri=self.root.as_uri(),
            processId=None,
            workspaceFolders=[dict(uri=self.root.as_uri(), name=self.root.name)],
            capabilities=dict(
                workspace=dict(configuration=True, workspaceFolders=True),
                textDocument=dict(
                    hover=dict(contentFormat=["markdown"]),
                    completion=dict(completionItem=dict(snippetSupport=True)) if self.snippets else {},
                    diagnostic={},
                ),
            ),
        )
        self.notify("initialized")
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self.call("shutdown")
            self.notify("exit")
            self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()

    def notify(self, method: str, **params) -> None:
        send(self.proc.stdin, method=method, params=params)

    def call(self, method: str, **params):
        req_id = next(self._seq)
        t0 = time.monotonic()
        send(self.proc.stdin, method=method, id=req_id, params=params)
        while True:
            msg = read(self.proc.stdout)
            if "method" in msg:
                if "id" in msg:
                    items = msg.get("params", {}).get("items", [])
                    value = (
                        [{} for _ in items]
                        if msg["method"] == "workspace/configuration"
                        else None
                    )
                    send(self.proc.stdin, id=msg["id"], result=value)
            elif msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"{method} failed: {msg['error']}")
                return msg.get("result"), round((time.monotonic() - t0) * 1000, 1)

    def open_file(self, rel: str) -> tuple[dict[str, str], list[str], str]:
        p = self.root / rel
        src = p.read_text(encoding="utf-8-sig")
        doc = dict(uri=p.as_uri())
        self.notify(
            "textDocument/didOpen",
            textDocument=dict(**doc, languageId="csharp", version=1, text=src),
        )
        return doc, src.splitlines(), src

    def rss(self) -> tuple[float, str]:
        return tree_rss_mib(self.proc.pid)


def pos(lines: list[str], needle: str, offset: int) -> dict[str, int]:
    ln = next(i for i, s in enumerate(lines) if needle in s)
    return dict(line=ln, character=lines[ln].index(needle) + offset)


def scenario_auto_all_assets_and_urp_promotion(root: Path) -> None:
    print("\n=== Scenario 1: auto mode — 37 Assets diagnostics + URP on-demand F12 ===")
    with LspClient(root, "auto") as c:
        doc1, lines1, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        hover, _ = c.call("textDocument/hover", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))
        t_first = round(time.monotonic() - c.start, 3)
        assert "Clamps value" in str(hover), hover

        # Engine DLL (no csproj) F12 must NOT leak csharp:/ URI.
        mathf_def, ms = c.call("textDocument/definition", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))
        assert not any("csharp:" in str(x) for x in (mathf_def or [])), mathf_def
        print(f"  First hover: {t_first}s | Mathf.Clamp01 F12 safe={mathf_def} ({ms}ms)")

        # Cross-assembly references (Assembly-CSharp <-> Assembly-CSharp-Editor)
        refs, ms = c.call(
            "textDocument/references",
            textDocument=doc1,
            position=pos(lines1, "Ease(Curve", 6),
            context={"includeDeclaration": False},
        )
        assert len(refs) == 6 and any("MmdReader.cs" in r["uri"] for r in refs), refs
        print(f"  Cross-asm Curve refs: {len(refs)} ({ms}ms)")

        # Check all 37 Assets files have 0 semantic errors!
        err_count = 0
        file_count = 0
        for csproj_name in ("Assembly-CSharp.csproj", "Assembly-CSharp-Editor.csproj"):
            tree = ET.parse(root / csproj_name)
            for el in tree.iter():
                if el.tag.split("}", 1)[-1] == "Compile" and "Include" in el.attrib:
                    rel = el.attrib["Include"].replace("\\", "/")
                    d, _, _ = c.open_file(rel)
                    diag, _ = c.call("textDocument/diagnostic", textDocument=d)
                    errs = [x for x in diag.get("items", []) if x.get("severity") == 1]
                    file_count += 1
                    if errs:
                        err_count += len(errs)
                        print(f"  UNEXPECTED ERROR in {rel}: {errs[:2]}")
        assert err_count == 0 and file_count == 37, (file_count, err_count)
        rss_before, detail_before = c.rss()
        print(f"  All {file_count} Assets files diagnostics: 0 errors | RSS={rss_before} MiB ({detail_before})")

        # URP hover via precompiled DLL + on-demand F12 promotion to real PackageCache source!
        doc2, lines2, _ = c.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        urp_hover, ms = c.call(
            "textDocument/hover",
            textDocument=doc2,
            position=pos(lines2, "ScriptableRendererFeature", 4),
        )
        assert "ScriptableRendererFeature" in str(urp_hover), urp_hover
        print(f"  URP hover via precompiled DLL: OK ({ms}ms)")

        urp_def, ms = c.call(
            "textDocument/definition",
            textDocument=doc2,
            position=pos(lines2, "ScriptableRendererFeature", 4),
        )
        assert urp_def and "ScriptableRendererFeature.cs" in urp_def[0]["uri"] and urp_def[0]["uri"].startswith("file://"), urp_def
        rss_after, detail_after = c.rss()
        print(f"  URP F12 on-demand promotion: {Path(urp_def[0]['uri']).name} ({ms}ms) | RSS={rss_after} MiB ({detail_after})")


def scenario_lazy_unsaved_utf16_and_cross_asm_refs(root: Path) -> None:
    print("\n=== Scenario 2: lazy mode (Runtime -> Editor) — unsaved Chinese+Emoji edit across swap ===")
    with LspClient(root, "lazy") as c:
        doc1, lines1, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        hover, _ = c.call("textDocument/hover", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))
        t_first = round(time.monotonic() - c.start, 3)
        assert "Clamps value" in str(hover), hover
        rss_init, detail_init = c.rss()
        print(f"  Lazy 1-proj first hover: {t_first}s | RSS={rss_init} MiB ({detail_init})")

        # Apply unsaved UTF-16 edit: prepend Chinese + Emoji comment on the Clamp01 line AND break Clamp01 -> Clap01!
        pt = pos(lines1, "Mathf.Clamp01", 9)
        line_idx = pt["line"]
        # Insert "/* 中文🚀 */ " at start of line, then delete 'm' in Clamp01 (UTF-16 shifted by len("/* 中文🚀 */ ".encode('utf-16-le'))//2 = 11!)
        prefix = "/* 中文🚀 */ "
        utf16_shift = len(prefix.encode("utf-16-le")) // 2
        c.notify(
            "textDocument/didChange",
            textDocument=dict(**doc1, version=2),
            contentChanges=[
                dict(
                    range=dict(
                        start=dict(line=line_idx, character=0),
                        end=dict(line=line_idx, character=0),
                    ),
                    text=prefix,
                ),
                dict(
                    range=dict(
                        start=dict(line=line_idx, character=pt["character"] + utf16_shift),
                        end=dict(line=line_idx, character=pt["character"] + utf16_shift + 1),
                    ),
                    text="",
                ),
            ],
        )
        diag_before, _ = c.call("textDocument/diagnostic", textDocument=doc1)
        assert "CS0117" in str(diag_before), diag_before

        # Trigger cross-assembly references on Curve -> promotes Assembly-CSharp-Editor!
        refs, ms = c.call(
            "textDocument/references",
            textDocument=doc1,
            position=pos(lines1, "Ease(Curve", 6),
            context={"includeDeclaration": False},
        )
        assert len(refs) == 6 and any("MmdReader.cs" in r["uri"] for r in refs), refs
        print(f"  Lazy cross-asm Curve refs promoted Editor: {len(refs)} refs ({ms}ms)")

        # Unsaved Chinese+Emoji+Clap01 edit MUST survive backend swap!
        diag_after, ms = c.call("textDocument/diagnostic", textDocument=doc1)
        assert "CS0117" in str(diag_after), diag_after
        print(f"  Unsaved Chinese+Emoji edit preserved after swap: CS0117 intact ({ms}ms)")

        # Revert Clap01 -> Clamp01 using UTF-16 offset after emoji -> 0 errors!
        c.notify(
            "textDocument/didChange",
            textDocument=dict(**doc1, version=3),
            contentChanges=[
                dict(
                    range=dict(
                        start=dict(line=line_idx, character=pt["character"] + utf16_shift),
                        end=dict(line=line_idx, character=pt["character"] + utf16_shift),
                    ),
                    text="m",
                )
            ],
        )
        diag_fixed, ms = c.call("textDocument/diagnostic", textDocument=doc1)
        errs = [x for x in diag_fixed.get("items", []) if x.get("severity") == 1]
        assert not errs, errs
        print(f"  UTF-16 recovery edit after swap: 0 errors ({ms}ms)")


def scenario_lazy_reverse_editor_to_runtime(root: Path) -> None:
    print("\n=== Scenario 3: lazy mode (Editor -> Runtime) — stale DLL guard + cross-asm refs ===")
    with LspClient(root, "lazy") as c:
        doc, lines, _ = c.open_file("Assets/MMD/Editor/Readers/MmdReader.cs")
        hover, _ = c.call("textDocument/hover", textDocument=doc, position=pos(lines, "VmdAsset v", 2))
        t_first = round(time.monotonic() - c.start, 3)
        assert "VmdAsset" in str(hover), hover
        print(f"  Editor-first hover on VmdAsset: {t_first}s")

        vmd_def, ms = c.call("textDocument/definition", textDocument=doc, position=pos(lines, "VmdAsset v", 2))
        assert vmd_def and "VmdAsset.cs" in vmd_def[0]["uri"] and vmd_def[0]["uri"].startswith("file://"), vmd_def
        print(f"  Editor -> Runtime F12 on VmdAsset: {Path(vmd_def[0]['uri']).name} ({ms}ms)")

        # Cross-assembly references to type VmdAsset from Editor must include both Runtime and Editor files!
        refs, ms = c.call(
            "textDocument/references",
            textDocument=doc,
            position=pos(lines, "VmdAsset v", 2),
            context={"includeDeclaration": False},
        )
        has_runtime = any("/Assets/MMD/Runtime/" in r["uri"] for r in (refs or []))
        has_editor = any("/Assets/MMD/Editor/" in r["uri"] for r in (refs or []))
        assert has_runtime and has_editor and len(refs) >= 6, refs
        print(f"  Editor -> Runtime Shift+F12 on VmdAsset: {len(refs)} refs (Runtime+Editor) ({ms}ms)")

        # Constructor references on `new Curve(...)` are exact (4 calls in MmdReader.cs).
        ctor_refs, ms = c.call(
            "textDocument/references",
            textDocument=doc,
            position=pos(lines, "new Curve", 4),
            context={"includeDeclaration": False},
        )
        assert len(ctor_refs) == 4, ctor_refs
        print(f"  Constructor Shift+F12 on `new Curve`: {len(ctor_refs)} refs ({ms}ms)")


def scenario_watched_file_project_sync(root: Path) -> None:
    print("\n=== Scenario 5: auto mode — workspace/didChangeWatchedFiles auto-sync ===")
    with LspClient(root, "auto") as c:
        doc1, lines1, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        hover1, _ = c.call("textDocument/hover", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))
        assert "Clamps value" in str(hover1), hover1

        t0 = time.monotonic()
        c.notify(
            "workspace/didChangeWatchedFiles",
            changes=[dict(uri=(root / "Assembly-CSharp.csproj").as_uri(), type=2)],
        )
        hover2, ms = c.call("textDocument/hover", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))
        dt = round((time.monotonic() - t0) * 1000, 1)
        assert "Clamps value" in str(hover2), hover2
        print(f"  Project reload on watched .csproj change: OK (total {dt}ms, hover {ms}ms)")


def scenario_direct_package_didopen(root: Path) -> None:
    print("\n=== Scenario 4: auto mode — direct didOpen on Library/PackageCache file ===")
    with LspClient(root, "auto") as c:
        doc1, lines1, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        c.call("textDocument/hover", textDocument=doc1, position=pos(lines1, "Mathf.Clamp01", 9))

        pkg_rel = "Library/PackageCache/com.unity.render-pipelines.universal@2a6014b851d8/Runtime/ScriptableRendererFeature.cs"
        t0 = time.monotonic()
        pkg_doc, pkg_lines, _ = c.open_file(pkg_rel)
        pkg_hover, ms = c.call(
            "textDocument/hover",
            textDocument=pkg_doc,
            position=pos(pkg_lines, "class ScriptableRendererFeature", 8),
        )
        dt = round((time.monotonic() - t0) * 1000, 1)
        assert "ScriptableRendererFeature" in str(pkg_hover), pkg_hover
        print(f"  PackageCache didOpen auto-promotion + hover: OK (total {dt}ms, hover {ms}ms)")


def scenario_hover_enhancement_7_symbols(root: Path) -> None:
    print("\n=== Scenario 6: auto mode — Hover enhancement across 7 target symbols + lifecycle ===")
    with LspClient(root, "auto") as c:
        d1, l1, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        d2, l2, _ = c.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        d3, l3, _ = c.open_file("Assets/MMD/Runtime/Animation/MmdAnimator.cs")

        def check(label: str, doc, p, must_have: list[str], must_not: list[str] = ()):
            h, first_ms = c.call("textDocument/hover", textDocument=doc, position=p)
            warm = [c.call("textDocument/hover", textDocument=doc, position=p)[1] for _ in range(5)]
            med = round(statistics.median(warm), 2)
            md = h.get("contents", {}).get("value") if isinstance(h, dict) else ""
            prose = md.split("```", 2)[2] if md.count("```") >= 2 else md
            for s in must_have:
                assert s in md, f"[{label}] missing {s!r} in:\n{md}"
            for s in must_not:
                assert s not in prose, f"[{label}] forbidden {s!r} in prose:\n{prose}"
            assert med <= 3.0, f"[{label}] warm hover median {med}ms > 3ms"
            print(f"  {label}: OK (first={first_ms}ms, warm_med={med}ms)")

        # 1. Mathf.Clamp01: [Pure], public static, no empty Parameters:, ScriptReference 6000.6
        check(
            "Mathf.Clamp01",
            d1,
            pos(l1, "Mathf.Clamp01", 9),
            [
                "// UnityEngine.Mathf · UnityEngine.CoreModule",
                "[Pure]",
                "public static float Clamp01(float value)",
                "Clamps value between 0 and 1 and returns value.",
                "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/Mathf.Clamp01.html",
            ],
            ["Parameters:", "``", "**"],
        )

        # 2. Curve: complete struct declaration + Assembly-CSharp + clickable Source link
        check(
            "Curve",
            d1,
            pos(l1, "Ease(Curve", 6),
            [
                "// MMD.Runtime.Assets.VmdAsset · Assembly-CSharp",
                "public struct Curve",
                "[Source: VmdAsset.cs](file://",
            ],
            ["``", "**"],
        )

        # 3. MmdOutlineRendererFeature: full inheritance chain + summary + Source link
        check(
            "MmdOutlineRendererFeature",
            d2,
            pos(l2, "class MmdOutlineRendererFeature", 8),
            [
                "// MMD.Runtime.Rendering · Assembly-CSharp",
                "public sealed class MmdOutlineRendererFeature : ScriptableRendererFeature",
                "Lightweight URP Render Graph feature",
                "[Source: MmdOutlineRendererFeature.cs](file://",
            ],
            ["``", "**"],
        )

        # 4 & 5. Unpromoted URP DLL symbols: full declaration + package /// summary + Source link
        check(
            "ScriptableRendererFeature (unpromoted DLL)",
            d2,
            pos(l2, "ScriptableRendererFeature", 4),
            [
                "// UnityEngine.Rendering.Universal · Unity.RenderPipelines.Universal.Runtime",
                "public abstract partial class ScriptableRendererFeature : ScriptableObject, IDisposable",
                "inject render passes into the renderer",
                "[Source: ScriptableRendererFeature.cs](file://",
            ],
            ["``", "**"],
        )
        check(
            "EnqueuePass (unpromoted DLL)",
            d2,
            pos(l2, "EnqueuePass", 3),
            [
                "// UnityEngine.Rendering.Universal.ScriptableRenderer · Unity.RenderPipelines.Universal.Runtime",
                "public void EnqueuePass(ScriptableRenderPass pass)",
                "Enqueues a render pass for execution.",
                "- pass — Render pass to be enqueued.",
                "[Source: ScriptableRenderer.cs](file://",
            ],
            ["``", "**"],
        )

        # 6. CameraType.Reflection: enum numeric value + summary + ScriptReference
        check(
            "CameraType.Reflection",
            d2,
            pos(l2, "CameraType.Reflection", 14),
            [
                "// UnityEngine.CameraType · UnityEngine.CoreModule",
                "CameraType.Reflection = 16",
                "rendering reflection probes",
                "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/CameraType.Reflection.html",
            ],
            ["``", "**"],
        )

        # 7. Mathf.Clamp (in-memory edit): [Pure], non-empty params + Returns: + ScriptReference
        pt = pos(l1, "Mathf.Clamp01", 6)
        c.notify(
            "textDocument/didChange",
            textDocument=dict(**d1, version=2),
            contentChanges=[
                dict(
                    range=dict(
                        start=pt,
                        end=dict(line=pt["line"], character=pt["character"] + 7),
                    ),
                    text="Clamp(t, 0f, 1f); // ",
                )
            ],
        )
        check(
            "Mathf.Clamp",
            d1,
            dict(line=pt["line"], character=pt["character"] + 2),
            [
                "// UnityEngine.Mathf · UnityEngine.CoreModule",
                "[Pure]",
                "public static float Clamp(float value, float min, float max)",
                "- value —",
                "- min —",
                "- max —",
                "- Returns:",
                "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/Mathf.Clamp.html",
            ],
            ["``", "**"],
        )

        # Bonus: Unity MonoBehaviour lifecycle message (LateUpdate in MmdAnimator.cs)
        check(
            "MonoBehaviour.LateUpdate (lifecycle)",
            d3,
            pos(l3, "void LateUpdate", 6),
            [
                "void LateUpdate()",
                "LateUpdate is called",
                "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/MonoBehaviour.LateUpdate.html",
                "[Source: MmdAnimator.cs](file://",
            ],
            ["``", "**"],
        )


def scenario_typing_push_diag_and_completions(root: Path) -> None:
    print("\n=== Scenario 7: auto mode — fast push diagnostics + Rider-grade completions ===")
    with LspClient(root, "auto") as c:
        d1, l1, src1 = c.open_file("Assets/MMD/Runtime/Animation/MmdSampler.cs")
        d2, l2, src2 = c.open_file("Assets/MMD/Runtime/Animation/MmdAnimator.cs")
        c.call("textDocument/hover", textDocument=d1, position=pos(l1, "Mathf.Clamp01", 9))

        # 1. Member completion sets isIncomplete=False for 0ms local filtering in Winc
        ln = next(i for i, s in enumerate(l1) if "Mathf.Clamp01" in s)
        col_dot = l1[ln].index("Mathf.Clamp01") + 6
        res_m, ms_m = c.call("textDocument/completion", textDocument=d1, position=dict(line=ln, character=col_dot))
        assert res_m["isIncomplete"] is False and len(res_m["items"]) >= 50, res_m
        print(f"  Member 'Mathf.' completion: {ms_m}ms, isIncomplete=False, count={len(res_m['items'])}")

        # 2. Unimported auto-using completions (BCL + URP + CamelCase)
        for ver, typed, expected_lbl, expected_ns in [
            (2, "StringBuil", "StringBuilder", "System.Text"),
            (3, "SRF", "ScriptableRendererFeature", "UnityEngine.Rendering.Universal"),
        ]:
            ins = f"            {typed}"
            txt = "\n".join(l1[:ln] + [ins] + l1[ln:])
            c.notify("textDocument/didChange", textDocument=dict(**d1, version=ver), contentChanges=[dict(text=txt)])
            res, ms = c.call("textDocument/completion", textDocument=d1, position=dict(line=ln, character=len(ins)))
            hit = next((x for x in res["items"] if x["label"] == expected_lbl), None)
            assert hit is not None and expected_ns in str(hit.get("additionalTextEdits")), (typed, hit)
            resolved, ms_r = c.call("completionItem/resolve", **hit)
            assert resolved["label"] == expected_lbl
            print(f"  Auto-using '{typed}' -> {expected_lbl} ({expected_ns}): {ms}ms (resolve {ms_r}ms)")

        # 3. MonoBehaviour lifecycle snippet (`void Awa` -> Awake) + member priority (`tr` -> transform)
        ln2 = next(i for i, s in enumerate(l2) if "void LateUpdate" in s)
        txt_awa = "\n".join(l2[:ln2] + ["        void Awa"] + l2[ln2:])
        c.notify("textDocument/didChange", textDocument=dict(**d2, version=2), contentChanges=[dict(text=txt_awa)])
        res_awa, ms_awa = c.call("textDocument/completion", textDocument=d2, position=dict(line=ln2, character=16))
        awa = next((x for x in res_awa["items"] if x["label"] == "Awake"), None)
        assert awa is not None and awa.get("insertTextFormat") == 2 and "Awake()" in awa.get("insertText", ""), awa
        print(f"  Unity lifecycle 'void Awa' -> Awake snippet: {ms_awa}ms")

        txt_tr = "\n".join(l2[: ln2 + 2] + ["            tr"] + l2[ln2 + 2 :])
        c.notify("textDocument/didChange", textDocument=dict(**d2, version=3), contentChanges=[dict(text=txt_tr)])
        res_tr, ms_tr = c.call("textDocument/completion", textDocument=d2, position=dict(line=ln2 + 2, character=14))
        tr_item = next(x for x in res_tr["items"] if x["label"] == "transform")
        ref_item = next(x for x in res_tr["items"] if x["label"] == "TrackedReference")
        assert tr_item["sortText"] < ref_item["sortText"], (tr_item, ref_item)
        print(f"  Relevance rank 'tr' (transform < TrackedReference): OK ({ms_tr}ms)")

        # 4. Real user repro: MmdOutlineRendererFeature.cs lines 40-41 (`ren`, `renderingData.`, `renderingData.cameraData.`)
        d3, l3, _ = c.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        ins_ren = "\n".join(l3[:40] + ["            ren"] + l3[40:])
        c.notify("textDocument/didChange", textDocument=dict(**d3, version=2), contentChanges=[dict(text=ins_ren)])
        res_ren, ms_ren = c.call("textDocument/completion", textDocument=d3, position=dict(line=40, character=15))
        assert res_ren["isIncomplete"] is False, res_ren["isIncomplete"]
        top_ren = sorted(res_ren["items"], key=lambda x: x["sortText"])
        assert [top_ren[0]["label"], top_ren[1]["label"]] == ["renderingData", "renderer"], top_ren[:4]
        assert top_ren[1]["labelDetails"]["description"] == "ScriptableRenderer"
        assert top_ren[0]["labelDetails"]["description"] == "RenderingData"
        print(f"  'ren' in MmdOutlineRendererFeature: #1 renderingData (recent reference), #2 renderer w/ types ({ms_ren}ms)")

        ins_rd = "\n".join(l3[:40] + ["            renderingData."] + l3[40:])
        c.notify("textDocument/didChange", textDocument=dict(**d3, version=3), contentChanges=[dict(text=ins_rd)])
        res_rd, ms_rd = c.call("textDocument/completion", textDocument=d3, position=dict(line=40, character=26))
        rd_sorted = sorted(res_rd["items"], key=lambda x: x["sortText"])
        assert rd_sorted[0]["label"] == "cameraData" and rd_sorted[0]["labelDetails"]["description"] == "CameraData"
        assert rd_sorted[-1]["label"] == "ToString" and rd_sorted[-4]["label"] == "Equals"
        print(f"  'renderingData.' order & types (cameraData..supportsDynamicBatching > Equals..ToString): OK ({ms_rd}ms)")

        ins_cd = "\n".join(l3[:40] + ["            renderingData.cameraData."] + l3[40:])
        c.notify("textDocument/didChange", textDocument=dict(**d3, version=4), contentChanges=[dict(text=ins_cd)])
        res_cd, ms_cd = c.call("textDocument/completion", textDocument=d3, position=dict(line=40, character=37))
        cd_cam = next(x for x in res_cd["items"] if x["label"] == "cameraType")
        assert cd_cam["labelDetails"]["description"] == "ref CameraType", cd_cam
        print(f"  Chained 'renderingData.cameraData.' types: OK ({ms_cd}ms)")


def main() -> None:
    root = Path(sys.argv[1]).resolve()
    signal.signal(signal.SIGALRM, lambda *_: sys.exit("Phase 2 verification timed out"))
    signal.alarm(240)
    scenario_auto_all_assets_and_urp_promotion(root)
    scenario_lazy_unsaved_utf16_and_cross_asm_refs(root)
    scenario_lazy_reverse_editor_to_runtime(root)
    scenario_direct_package_didopen(root)
    scenario_watched_file_project_sync(root)
    scenario_hover_enhancement_7_symbols(root)
    scenario_typing_push_diag_and_completions(root)
    print("\nALL PHASE 2 SCENARIOS PASSED!")


if __name__ == "__main__":
    main()
