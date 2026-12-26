"""Unit and integration tests for Winc2Unity workspace, metadata, and proxy logic."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from completion import CompletionEnhancer, _camel_match_score, _compute_using_insertion
from configure import configure
from hover import (
    AnnotationStore,
    HoverEnhancer,
    _build_script_reference_url,
    format_winc_hover,
    parse_raw_hover,
)
from metadata import TypeIndex, extract_decompiled_type, read_single_type_metadata, read_typedefs
from proxy import (
    DocumentStore,
    _filter_metadata_uris,
    apply_content_changes,
    read_rpc_message,
    write_rpc_message,
)
from workspace import MSBUILD_NS, UnityWorkspace, projects, solution


def _write_csproj(
    path: Path,
    *,
    assembly_name: str | None = None,
    compiles: list[str] = (),
    project_refs: list[str] = (),
    references: list[tuple[str, str]] = (),
    nones: list[str] = (),
    sdk_style: bool = False,
) -> None:
    if sdk_style:
        proj = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
        q = lambda tag: tag
    else:
        ET.register_namespace("", MSBUILD_NS)
        proj = ET.Element(f"{{{MSBUILD_NS}}}Project", ToolsVersion="4.0")
        q = lambda tag: f"{{{MSBUILD_NS}}}{tag}"

    pg = ET.SubElement(proj, q("PropertyGroup"))
    ET.SubElement(pg, q("AssemblyName")).text = assembly_name or path.stem
    ET.SubElement(pg, q("BaseDirectory")).text = "."
    ET.SubElement(pg, q("OutputPath")).text = f"Temp/Bin/Debug/{path.stem}/"

    ig = ET.SubElement(proj, q("ItemGroup"))
    for c in compiles:
        ET.SubElement(ig, q("Compile"), Include=c)
    for n in nones:
        ET.SubElement(ig, q("None"), Include=n)
    for name, hint in references:
        r = ET.SubElement(ig, q("Reference"), Include=name)
        ET.SubElement(r, q("HintPath")).text = hint
    for pr in project_refs:
        ET.SubElement(ig, q("ProjectReference"), Include=pr)

    ET.indent(proj)
    ET.ElementTree(proj).write(path, encoding="utf-8", xml_declaration=True)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "cache"
        self.root = Path(tmp.name).resolve() / "案例 & Unity"
        self.root.mkdir()
        (self.root / "Assets").mkdir()
        (self.root / "ProjectSettings").mkdir()
        (self.root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.6.9f1\n")
        self.config = self.root / "config.json"
        self.sln = self.root / (self.root.name + ".sln")
        self.slnx = self.root / (self.root.name + ".slnx")
        self.cs = self.root / "Assembly-CSharp.csproj"
        self.cs.touch()

    def test_prefers_sln_without_player(self):
        self.slnx.write_text('<Solution><Project Path="Missing.csproj"/></Solution>')
        self.sln.write_text(
            '\ufeffProject("a") = "C#", "Assembly-CSharp.csproj", "x"\r\n'
            'Project("a") = "Player", "Assembly-CSharp.Player.csproj", "y"'
        )
        self.assertEqual(projects(self.root), [self.cs])

    def test_xml_and_cache(self):
        self.slnx.write_text('<Solution><Project Path="Assembly-CSharp.csproj"/></Solution>')
        target = solution(self.root, self.cache)
        self.assertEqual(ET.parse(target).find("Project").get("Path"), str(self.cs))
        before = target.stat().st_mtime_ns
        self.assertEqual(solution(self.root, self.cache).stat().st_mtime_ns, before)
        self.assertFalse(target.is_relative_to(self.root))

    def test_rejects_missing_and_external(self):
        (self.root.parent / "External.csproj").touch()
        for rel in ["Missing.csproj", "../External.csproj", "Only.Player.csproj"]:
            self.slnx.write_text(f'<Solution><Project Path="{rel}"/></Solution>')
            with self.assertRaises(ValueError):
                projects(self.root)

    def test_preserves_user_settings(self):
        before = {"editor": {"size": 16}, "lsp": {"enabled": True, "commands": {"rust": "other"}}}
        self.config.write_text(json.dumps(before))
        for remove in [False, False, True, True]:
            configure(self.config, remove)
        self.assertEqual(json.loads(self.config.read_text()), before)

    def test_never_replaces_provider(self):
        original = '{"lsp":{"commands":{"csharp":"other"}}}'
        self.config.write_text(original)
        for remove in (True, False):
            with self.assertRaises(SystemExit):
                configure(self.config, remove)
        self.assertEqual(self.config.read_text(), original)


class Phase2WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "cache"
        self.root = Path(tmp.name).resolve() / "Unity & 工程"
        (self.root / "Assets" / "Runtime").mkdir(parents=True)
        (self.root / "Assets" / "Editor").mkdir(parents=True)
        (self.root / "Library" / "PackageCache" / "com.pkg.a@1.0").mkdir(parents=True)
        (self.root / "Library" / "PackageCache" / "com.pkg.b@1.0").mkdir(parents=True)
        (self.root / "Library" / "ScriptAssemblies").mkdir(parents=True)

        self.rt_cs = self.root / "Assets/Runtime/Game.cs"
        self.ed_cs = self.root / "Assets/Editor/GameEditor.cs"
        self.pkg_a_cs = self.root / "Library/PackageCache/com.pkg.a@1.0/PkgA.cs"
        self.pkg_b_cs = self.root / "Library/PackageCache/com.pkg.b@1.0/PkgB.cs"
        for f in (self.rt_cs, self.ed_cs, self.pkg_a_cs, self.pkg_b_cs):
            f.write_text("class Dummy {}\n")

        # Dependency chain: Assembly-CSharp-Editor -> Assembly-CSharp -> PkgA -> PkgB
        _write_csproj(
            self.root / "PkgB.csproj",
            compiles=["Library/PackageCache/com.pkg.b@1.0/PkgB.cs"],
        )
        _write_csproj(
            self.root / "PkgA.csproj",
            compiles=["Library/PackageCache/com.pkg.a@1.0/PkgA.cs"],
            project_refs=["PkgB.csproj"],
        )
        _write_csproj(
            self.root / "Assembly-CSharp.csproj",
            compiles=["Assets/Runtime/Game.cs"],
            project_refs=["PkgA.csproj"],
            nones=["Library/PackageCache/com.pkg.a@1.0/package.json"],
        )
        _write_csproj(
            self.root / "Assembly-CSharp-Editor.csproj",
            compiles=["Assets/Editor/GameEditor.cs"],
            project_refs=["Assembly-CSharp.csproj", "PkgA.csproj"],
        )
        (self.root / f"{self.root.name}.slnx").write_text(
            "<Solution>"
            '<Project Path="Assembly-CSharp.csproj"/>'
            '<Project Path="Assembly-CSharp-Editor.csproj"/>'
            '<Project Path="PkgA.csproj"/>'
            '<Project Path="PkgB.csproj"/>'
            "</Solution>"
        )

        # Create fresh precompiled DLLs for all 4 projects (mtime newer than .cs files)
        future = self.rt_cs.stat().st_mtime_ns + 5_000_000_000
        for asm in ("Assembly-CSharp", "Assembly-CSharp-Editor", "PkgA", "PkgB"):
            dll = self.root / "Library/ScriptAssemblies" / f"{asm}.dll"
            dll.write_bytes(b"MZ")
            os.utime(dll, ns=(future, future))

    def test_dll_reuse_and_transitive_closure(self):
        ws = UnityWorkspace(self.root)
        self.assertEqual(ws.editable_projects, {"Assembly-CSharp", "Assembly-CSharp-Editor"})
        self.assertEqual(ws.reverse_closure("Assembly-CSharp"), {"Assembly-CSharp", "Assembly-CSharp-Editor"})
        self.assertEqual(ws.reverse_closure("PkgB"), {"PkgB", "PkgA", "Assembly-CSharp", "Assembly-CSharp-Editor"})

        slnx, active = ws.materialize_solution({"Assembly-CSharp"}, self.cache)
        self.assertEqual(active, frozenset({"Assembly-CSharp"}))
        # Shadow csproj must replace PkgA with DLL AND inject transitive PkgB DLL, while stripping <None>.
        shadow_cs = slnx.parent / "Assembly-CSharp.csproj"
        tree = ET.parse(shadow_cs)
        strip = lambda t: t.split("}", 1)[-1]
        proj_refs = [el.attrib["Include"] for el in tree.iter() if strip(el.tag) == "ProjectReference"]
        dll_refs = {el.attrib["Include"] for el in tree.iter() if strip(el.tag) == "Reference"}
        nones = [el for el in tree.iter() if strip(el.tag) == "None"]
        compiles = [el.attrib["Include"] for el in tree.iter() if strip(el.tag) == "Compile"]

        self.assertEqual(proj_refs, [])
        self.assertEqual(dll_refs, {"PkgA", "PkgB"})
        self.assertEqual(nones, [])
        self.assertEqual(compiles, [str(self.rt_cs.resolve())])

    def test_missing_or_stale_dll_falls_back_to_source(self):
        # Remove PkgA.dll -> Assembly-CSharp must pull PkgA into active closure, while PkgB stays DLL!
        (self.root / "Library/ScriptAssemblies/PkgA.dll").unlink()
        ws = UnityWorkspace(self.root)
        slnx, active = ws.materialize_solution({"Assembly-CSharp"}, self.cache)
        self.assertEqual(active, frozenset({"Assembly-CSharp", "PkgA"}))

        # Make Assembly-CSharp.dll older than Game.cs -> Assembly-CSharp-Editor must pull Assembly-CSharp!
        (self.root / "Library/ScriptAssemblies/PkgA.dll").write_bytes(b"MZ")
        old_ns = self.rt_cs.stat().st_mtime_ns - 10_000_000_000
        os.utime(self.root / "Library/ScriptAssemblies/Assembly-CSharp.dll", ns=(old_ns, old_ns))
        ws = UnityWorkspace(self.root)
        _, active2 = ws.materialize_solution({"Assembly-CSharp-Editor"}, self.cache)
        self.assertEqual(active2, frozenset({"Assembly-CSharp-Editor", "Assembly-CSharp"}))

    def test_dirty_open_file_prevents_stale_dll_reuse(self):
        ws = UnityWorkspace(self.root)
        # Even though Assembly-CSharp.dll has newer mtime, marking Game.cs dirty forces source inclusion!
        _, active = ws.materialize_solution(
            {"Assembly-CSharp-Editor"}, self.cache, dirty_files={self.rt_cs.resolve()}
        )
        self.assertEqual(active, frozenset({"Assembly-CSharp-Editor", "Assembly-CSharp"}))

    def test_auto_mode_switches_to_lazy_on_large_project(self):
        ws = UnityWorkspace(self.root)
        self.assertFalse(ws.should_defer_editable("auto"))
        self.assertTrue(ws.should_defer_editable("lazy"))
        self.assertEqual(
            ws.choose_initial_active("lazy", open_files=[self.ed_cs]),
            {"Assembly-CSharp-Editor"},
        )
        self.assertEqual(
            ws.choose_initial_active("auto", open_files=[self.rt_cs]),
            {"Assembly-CSharp", "Assembly-CSharp-Editor"},
        )


class Phase2ProtocolAndMetadataTests(unittest.TestCase):
    def test_utf16_incremental_edits_with_chinese_and_emoji(self):
        text = "// 中文🚀test\nvar x = Mathf.Clamp01(t);\n"
        # "🚀" is 2 UTF-16 code units: "// "(3) + "中文"(2) + "🚀"(2) = UTF-16 col 7 -> "test"
        updated = apply_content_changes(
            text,
            [
                {
                    "range": {
                        "start": {"line": 0, "character": 7},
                        "end": {"line": 0, "character": 11},
                    },
                    "text": "完成",
                },
                {
                    "range": {
                        "start": {"line": 1, "character": 17},
                        "end": {"line": 1, "character": 18},
                    },
                    "text": "",
                },
            ],
        )
        self.assertEqual(updated, "// 中文🚀完成\nvar x = Mathf.Clap01(t);\n")

    def test_document_store_lifecycle(self):
        store = DocumentStore()
        uri = "file:///tmp/Test.cs"
        store.did_open({"textDocument": {"uri": uri, "languageId": "csharp", "version": 1, "text": "abc"}})
        self.assertEqual(len(store.dirty_paths()), 0)
        store.did_change({"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": "xyz"}]})
        self.assertEqual(store.all_docs()[0].text, "xyz")
        self.assertEqual(len(store.dirty_paths()), 1)
        store.did_save({"textDocument": {"uri": uri}})
        self.assertEqual(len(store.dirty_paths()), 0)
        store.did_close({"textDocument": {"uri": uri}})
        self.assertEqual(store.all_docs(), [])

    def test_metadata_uri_extraction_and_filtering(self):
        uri = "csharp:/tmp/Assembly-CSharp.csproj/decompiled/UnityEngine.Rendering.Universal.ScriptableRendererFeature.cs"
        self.assertEqual(
            extract_decompiled_type(uri),
            "UnityEngine.Rendering.Universal.ScriptableRendererFeature",
        )
        self.assertIsNone(extract_decompiled_type("file:///tmp/Foo.cs"))
        filtered = _filter_metadata_uris([{"uri": uri}, {"uri": "file:///tmp/Real.cs"}])
        self.assertEqual(filtered, [{"uri": "file:///tmp/Real.cs"}])

    def test_rpc_framing_roundtrip(self):
        buf = io.BytesIO()
        msg = {"jsonrpc": "2.0", "id": 1, "result": {"text": "中文🚀"}}
        write_rpc_message(buf, msg)
        buf.seek(0)
        self.assertEqual(read_rpc_message(buf), msg)

    def test_ecma335_reader_on_real_mmd4unity_dll_if_present(self):
        dll = (
            Path.home()
            / "Documents/Unity/Project/MMD4Unity/Library/ScriptAssemblies/Unity.RenderPipelines.Universal.Runtime.dll"
        )
        if not dll.is_file():
            self.skipTest("MMD4Unity ScriptAssemblies not present")
        types = read_typedefs(dll)
        self.assertIn("UnityEngine.Rendering.Universal.ScriptableRendererFeature", types)
        idx = TypeIndex()
        hit = idx.lookup(
            "UnityEngine.Rendering.Universal.ScriptableRendererFeature+Nested",
            {"Unity.RenderPipelines.Universal.Runtime": dll},
        )
        self.assertEqual(hit, {"Unity.RenderPipelines.Universal.Runtime"})

    def test_hover_markdown_cleanup_and_winc_rules(self):
        raw = (
            "```csharp\nfloat Mathf.Clamp01(float value)\n```\n\n"
            "Clamps value between 0 and 1 and returns value.\n\n"
            "Parameters:\n- ``value``:"
        )
        parsed = parse_raw_hover(raw)
        self.assertEqual(parsed.code, "float Mathf.Clamp01(float value)")
        self.assertEqual(parsed.summary, "Clamps value between 0 and 1 and returns value.")
        self.assertEqual(parsed.params, [])
        md = format_winc_hover(
            header_comment="UnityEngine.Mathf · UnityEngine.CoreModule",
            attributes=["Pure"],
            declaration="public static float Clamp01(float value)",
            summary=parsed.summary,
            params=parsed.params,
            returns=parsed.returns,
            extras=parsed.extras,
            links=[
                (
                    "Unity ScriptReference: Mathf.Clamp01",
                    "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/Mathf.Clamp01.html",
                )
            ],
        )
        self.assertIn("// UnityEngine.Mathf · UnityEngine.CoreModule", md)
        self.assertIn("[Pure]\npublic static float Clamp01(float value)", md)
        prose = md.split("```", 2)[2]
        self.assertNotIn("Parameters:", prose)
        self.assertNotIn("``", prose)
        self.assertNotIn("**", prose)
        self.assertIn("\n\n---\n\n", md)

    def test_hover_annotations_and_script_reference_urls(self):
        store = AnnotationStore()
        self.assertIn("Pure", store.get_attributes("UnityEngine.Mathf", "Clamp01", "float value"))
        self.assertIn(
            "Pure",
            store.get_attributes("UnityEngine.Mathf", "Clamp", "float value, float min, float max"),
        )
        msg = store.get_unity_message(["MonoBehaviour"], "LateUpdate")
        self.assertIsNotNone(msg)
        self.assertIn("Update", msg["description"])
        sr = _build_script_reference_url("6000.6", "UnityEngine.CameraType", "Reflection", True)
        self.assertEqual(
            sr,
            (
                "Unity ScriptReference: CameraType.Reflection",
                "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/CameraType.Reflection.html",
            ),
        )
        sr_prop = _build_script_reference_url("6000.6", "UnityEngine.Transform", "position", False)
        self.assertEqual(
            sr_prop[1],
            "https://docs.unity3d.com/6000.6/Documentation/ScriptReference/Transform-position.html",
        )

    def test_hover_silent_fallback_on_error(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "FallbackProj"
        (root / "Assets").mkdir(parents=True)
        (root / "Assets/A.cs").write_text("class A {}\n")
        _write_csproj(root / "Assembly-CSharp.csproj", compiles=["Assets/A.cs"])
        (root / f"{root.name}.slnx").write_text('<Solution><Project Path="Assembly-CSharp.csproj"/></Solution>')
        ws = UnityWorkspace(root)
        enh = HoverEnhancer(ws, TypeIndex())
        raw = {"contents": {"kind": "markdown", "value": "```csharp\nFoo\n```"}}

        def boom():
            raise RuntimeError("boom")

        out = enh.enhance(
            raw,
            generation=1,
            doc_uri="file:///tmp/A.cs",
            doc_version=1,
            position={"line": 0, "character": 0},
            doc_text="",
            active_projects={"Assembly-CSharp"},
            definition_lookup=boom,
        )
        self.assertEqual(out, raw)

    def test_ecma335_rich_metadata_enum_and_method_on_coremodule(self):
        dll = Path(
            "/Applications/Unity/6000.6.9f1/Unity.app/Contents/Resources/Scripting/Managed/UnityEngine/UnityEngine.CoreModule.dll"
        )
        if not dll.is_file():
            self.skipTest("Unity 6000.6 CoreModule.dll not present")
        cam = read_single_type_metadata(dll, "UnityEngine.CameraType")
        self.assertIsNotNone(cam)
        self.assertEqual(cam.kind, "enum")
        self.assertEqual(cam.fields["Reflection"].constant, 16)
        mathf = read_single_type_metadata(dll, "UnityEngine.Mathf")
        self.assertIsNotNone(mathf)
        self.assertEqual(mathf.methods["Clamp01"][0].modifiers, "public static")
        self.assertEqual(mathf.methods["Clamp01"][0].return_type, "float")

    def test_completion_camel_match_and_using_insertion(self):
        self.assertIsNotNone(_camel_match_score("SRF", "ScriptableRendererFeature"))
        self.assertIsNotNone(_camel_match_score("SB", "StringBuilder"))
        self.assertIsNone(_camel_match_score("XYZ", "StringBuilder"))
        self.assertLess(_camel_match_score("Cla", "Clamp"), _camel_match_score("Cla", "Clamp01"))

        src = "using System;\nusing UnityEngine;\n\nclass Foo {}\n"
        edit = _compute_using_insertion(src, "System.Text")
        self.assertEqual(edit["range"]["start"]["line"], 2)
        self.assertEqual(edit["newText"], "using System.Text;\n")

    def test_completion_lifecycle_and_auto_using_and_rerank(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "CompProj"
        (root / "Assets").mkdir(parents=True)
        (root / "Assets/Player.cs").write_text("class Player {}\n")
        _write_csproj(root / "Assembly-CSharp.csproj", compiles=["Assets/Player.cs"])
        (root / f"{root.name}.slnx").write_text('<Solution><Project Path="Assembly-CSharp.csproj"/></Solution>')
        ws = UnityWorkspace(root)
        enh = CompletionEnhancer(ws, TypeIndex(), TypeIndex(), AnnotationStore())

        # 1. Unity MonoBehaviour lifecycle snippet in class body
        src_mb = "using UnityEngine;\npublic class Player : MonoBehaviour\n{\n    void Awa\n}\n"
        res_mb = enh.enhance({"isIncomplete": False, "items": []}, doc_text=src_mb, line=3, character=12)
        awa = [x for x in res_mb["items"] if x["label"] == "Awake"]
        self.assertEqual(len(awa), 1)
        self.assertEqual(awa[0]["insertTextFormat"], 2)
        self.assertTrue(awa[0]["data"]["_wincUnitySynthetic"])
        self.assertIn("Awake()", awa[0]["insertText"])

        # 2. Auto-using unimported BCL type + member/local ranking ahead of global class
        src_body = "using UnityEngine;\npublic class Player : MonoBehaviour\n{\n    void Run() {\n        StringBuil\n    }\n}\n"
        raw_items = [
            {"label": "TrackedReference", "kind": 7},
            {"label": "transform", "kind": 10},
        ]
        res_body = enh.enhance({"isIncomplete": True, "items": raw_items}, doc_text=src_body, line=4, character=18)
        self.assertFalse(res_body["isIncomplete"])
        sb = [x for x in res_body["items"] if x["label"] == "StringBuilder"]
        self.assertEqual(len(sb), 1)
        self.assertEqual(sb[0]["labelDetails"]["description"], "System.Text")
        self.assertEqual(sb[0]["additionalTextEdits"][0]["newText"], "using System.Text;\n")
        # transform (kind 10) must rank ahead of TrackedReference (kind 7)
        tr_item = next(x for x in res_body["items"] if x["label"] == "transform")
        cls_item = next(x for x in res_body["items"] if x["label"] == "TrackedReference")
        self.assertLess(tr_item["sortText"], cls_item["sortText"])

        # 3. Member access: own fields/props ahead of System.Object Equals/ToString + case-insensitive order
        src_mem = (
            "using UnityEngine;\n"
            "public class Demo {\n"
            "    void F(string myName) {\n"
            "        myName.\n"
            "    }\n"
            "}\n"
        )
        raw_mem = [
            {"label": "Equals", "kind": 2},
            {"label": "ToString", "kind": 2},
            {"label": "cameraData", "kind": 5},
            {"label": "cullResults", "kind": 10},
        ]
        res_mem = enh.enhance({"isIncomplete": True, "items": raw_mem}, doc_text=src_mem, line=3, character=15)
        self.assertFalse(res_mem["isIncomplete"])
        ordered = [x["label"] for x in sorted(res_mem["items"], key=lambda x: x["sortText"])]
        self.assertEqual(ordered, ["cameraData", "cullResults", "Equals", "ToString"])
        eq = next(x for x in res_mem["items"] if x["label"] == "Equals")
        self.assertEqual(eq["labelDetails"], {"detail": "(object obj)", "description": "bool"})


if __name__ == "__main__":
    unittest.main()
