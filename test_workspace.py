"""Unit and integration tests for Winc2Unity workspace, metadata, and proxy logic."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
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
    UnityLspProxy,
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

    def test_migrates_only_our_legacy_launcher(self):
        old = str(Path(__file__).resolve().with_name("winc-unity-lsp"))
        csharp = {"command": old}
        self.config.write_text(json.dumps({"lsp": {"commands": {"csharp": csharp}}}))
        configure(self.config)
        saved = json.loads(self.config.read_text())["lsp"]["commands"]["csharp"]
        self.assertEqual(saved["command"], str(Path(old).with_name("winc-unity-csharp-lsp")))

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


class TypingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "Assets").mkdir()
        _write_csproj(root / "Assembly-CSharp.csproj", compiles=["Assets/A.cs"])
        (root / f"{root.name}.slnx").write_text('<Solution><Project Path="Assembly-CSharp.csproj"/></Solution>')
        self.proxy = UnityLspProxy(root, root / "server", root / "cache", in_stream=io.BytesIO(), out_stream=io.BytesIO())
        self.addCleanup(self.proxy._pool.shutdown)
        self.addCleanup(self.proxy._diag_pool.shutdown)
        self.child = self.proxy.child = Mock()
        self.child.call_async.side_effect = range(100, 120)
        self.reply = self.proxy._send_reply = Mock()
        self.dispatch = self.proxy._dispatch_client_message

    def test_late_replies_after_same_version_reopen(self):
        self.proxy._push_diag_enabled = False
        doc = {"uri": "file:///B.cs", "version": 1, "text": "class B {}"}
        self.dispatch({"method": "textDocument/didOpen", "params": {"textDocument": doc}})
        for i, method in enumerate(["textDocument/hover", "completionItem/resolve", "textDocument/signatureHelp"]):
            self.dispatch({"method": method, "id": i, "params": {"data": "same"}})
            callback = self.child.call_async.call_args.args[2]
            self.dispatch({"method": "textDocument/didClose", "params": {"textDocument": doc}})
            self.dispatch({"method": "textDocument/didOpen", "params": {"textDocument": doc}})
            callback({"result": {"detail": "old"}})
            self.assertEqual(self.reply.call_args.args[1]["error"]["code"], -32801)
        self.assertFalse(self.proxy._resolve_cache)

    def test_late_push_diagnostic_after_peer_change(self):
        uri = "file:///A.cs"
        self.proxy.docs.did_open({"textDocument": {"uri": uri, "version": 1}})
        self.proxy._send_to_client = Mock()

        def change_peer(method, params, callback):
            self.proxy._source_changed("file:///B.cs")
            callback({"result": {"items": [{"message": "old"}]}})
            return 1

        self.child.call_async.side_effect = change_peer
        self.proxy._run_push_diagnostics(uri, 1, self.proxy.generation, self.proxy._revision)
        self.child.call_async.assert_called_once()
        self.proxy._send_to_client.assert_not_called()

    def action(self, i, trigger=None):
        context = {} if trigger is None else {"triggerKind": trigger}
        self.dispatch({"method": "textDocument/codeAction", "id": i, "params": {"context": context}})

    def test_preempt_by_child_id_but_preserve_manual_and_other_requests(self):
        self.action(1, 1)
        self.action(2)
        self.action(3, 2)
        self.dispatch({"method": "textDocument/documentSymbol", "id": 4, "params": {}})
        self.dispatch({"method": "textDocument/completion", "id": 5, "params": {}})
        cancelled = [c.args[1]["id"] for c in self.child.notify.call_args_list if c.args[0] == "$/cancelRequest"]
        self.assertCountEqual(cancelled, [101, 102])
        self.child.call_async.call_args_list[1].args[2]({"error": {"code": -32800}})
        self.assertNotIn(2, self.proxy._inflight)
        self.reply.assert_called_once_with(2, {"error": {"code": -32800}})

    def test_quiet_period_and_client_cancel(self):
        with patch("proxy.time.monotonic", return_value=1.0) as now:
            self.action(1, 2)
            self.dispatch({"method": "textDocument/didChange", "params": {}})
            self.child.notify.assert_any_call("$/cancelRequest", {"id": 100})
            now.return_value = 1.25
            self.action(2, 2)
            self.reply.assert_called_once_with(2, {"result": []})
            self.action(3)
            self.action(4)
            self.dispatch({"method": "$/cancelRequest", "params": {"id": 3}})
            self.assertEqual(list(self.proxy._deferred_actions), [4])
            self.action(5, 1)
            self.assertEqual(self.child.call_async.call_count, 2)
            now.return_value = 1.41
            self.proxy._flush_actions()
            self.action(6, 2)
            self.assertEqual(self.child.call_async.call_count, 4)
            self.assertEqual(self.proxy._background_actions, {4, 6})

    def test_inline_response_does_not_leave_stale_cancellation(self):
        def immediate(method, params, callback):
            callback({"result": []})
            return 101
        self.child.call_async.side_effect = immediate
        self.action(1)
        self.proxy._preempt_actions()
        self.child.notify.assert_not_called()
        self.assertFalse(self.proxy._inflight)

    def test_history_local_filter_and_merged_trigger(self):
        hist = self.proxy.completion_enhancer.history
        hist.enabled = True
        items = [dict(label="perObjectData", kind=10)]
        def offer(ver, scope="T"):
            return hist.offer("uri", ver, 0, "data.", "", "", ("member", scope), items)
        self.assertIsNone(offer(1))
        hist.observe("uri", 2, "data.per")
        hist.observe("uri", 3, "data.perObjectData.")
        self.assertEqual(offer(4), "perObjectData")
        self.assertIsNone(offer(5, "Other"))
        hist.close("uri")
        hist.observe("uri", 6, "data.perObjectData")
        self.assertIsNone(offer(7, "Other"))

    def test_history_does_not_learn_single_keys_or_unrelated_edits(self):
        hist = self.proxy.completion_enhancer.history
        hist.enabled = True
        def offer(v):
            return hist.offer("uri", v, 0, "a.", "", "", ("member", "T"), [dict(label="abc", kind=5)])
        offer(1)
        for i, text in enumerate(["a.a", "a.ab", "a.abc"], 2):
            hist.observe("uri", i, text)
        self.assertIsNone(offer(5))
        hist.observe("uri", 6, "b.abc")
        self.assertIsNone(offer(7))

    def test_recent_and_expected_type(self):
        items = [dict(label=n, kind=6) for n in ("apple", "apricot")]
        src = "void F(string apple, int apricot) {\n    Use(apricot);\n"
        self.assertEqual(self.ranked(src + "ap", items)[0]["label"], "apricot")
        self.assertEqual(self.ranked(src + "string fruit = ap", items)[0]["label"], "apple")

    def test_snippet_guards(self):
        from completion_context import call_snippet
        for left, right in [("onClick += obj.", ""), ("obj.", "()"), ("nameof(", ")")]:
            item = dict(label="Run", kind=2)
            call_snippet(item, left, right)
            self.assertNotIn("insertText", item)
        server = dict(label="Run", kind=2, textEdit={"newText": "Run()"})
        call_snippet(server, "obj.", "")
        self.assertNotIn("insertText", server)
        item = dict(label="Run", kind=2, labelDetails=dict(detail="()"))
        call_snippet(item, "obj.", "")
        self.assertEqual(item["insertText"], "Run()$0")

    def test_postfix_scope_and_collisions(self):
        self.proxy.completion_enhancer.snippets = True
        src = "class C {\nvoid F(bool ready, int[] values) {\n"
        placeholder = dict(label="if", kind=10, insertText="if")
        results = self.ranked(src + "    ready.", [placeholder])
        self.assertEqual(sum(i["label"] == "if" for i in results), 1)
        block = next(i["textEdit"] for i in results if i["label"] == "if")
        self.assertEqual(block["range"]["start"], dict(line=2, character=4))
        self.assertIn("if (ready)", block["newText"])
        self.assertIn("foreach", [i["label"] for i in self.ranked(src + "values.", [dict(label="Length", kind=10)])])
        self.assertEqual(len(self.ranked(src + "var r = ready.", [placeholder])), 1)
        existing = dict(placeholder, textEdit={"newText": "already expanded"})
        self.assertIn(existing["textEdit"], [i.get("textEdit") for i in self.ranked(src + "ready.", [existing])])

    def start_dot(self):
        self.proxy.completion_enhancer.snippets = True
        self.proxy.docs.did_open(dict(textDocument=dict(uri="u", version=1, text="foo")))
        pos = dict(line=0, character=3)
        self.dispatch(dict(method="textDocument/didChange", params=dict(
            textDocument=dict(uri="u", version=2), contentChanges=[dict(range=dict(start=pos, end=pos), text=".")])))
        return self.child.call_async.call_args.args

    def test_prefetch_reuses_exact_result(self):
        method, params, callback = self.start_dot()
        callback(dict(result=[dict(label="Bar", kind=5)]))
        self.dispatch(dict(id=1, method=method, params=params))
        self.proxy._pool.shutdown()
        self.assertEqual(self.child.call_async.call_count, 1)
        self.assertEqual(self.reply.call_args.args[1]["result"]["items"][0]["label"], "Bar")

    def test_stale_change_cannot_overwrite_or_cancel_current_prefetch(self):
        self.start_dot()
        pending = self.proxy._prefetched
        self.child.notify.reset_mock()
        for version in (1, 2):
            self.dispatch(dict(method="textDocument/didChange", params=dict(
                textDocument=dict(uri="u", version=version), contentChanges=[dict(text="stale")])))
        self.assertEqual(self.proxy.docs.snapshot("u"), ("foo.", 2))
        self.assertIsNotNone(pending)
        self.assertIs(self.proxy._prefetched, pending)
        self.child.notify.assert_not_called()

    def test_prefetch_cancel_on_edit(self):
        self.start_dot()
        self.dispatch(dict(method="textDocument/didChange", params=dict(
            textDocument=dict(uri="u", version=3), contentChanges=[dict(text="foo.b")])))
        self.child.notify.assert_any_call("$/cancelRequest", {"id": 100})
        self.assertIsNone(self.proxy._prefetched)

    def test_member_prefetch_survives_batched_typing_and_reuses_result(self):
        self.proxy.completion_enhancer.snippets = True
        self.proxy.docs.did_open(dict(textDocument=dict(uri="u", version=1, text="            renderingData")))
        # Winc batches '.' and 'p' into a single didChange, then 'e' and 'r' into the next.
        self.dispatch(dict(method="textDocument/didChange", params=dict(
            textDocument=dict(uri="u", version=2),
            contentChanges=[
                dict(range=dict(start=dict(line=0, character=25), end=dict(line=0, character=25)), text="."),
                dict(range=dict(start=dict(line=0, character=26), end=dict(line=0, character=26)), text="p"),
            ],
        )))
        self.assertEqual(self.child.call_async.call_count, 1)
        callback = self.child.call_async.call_args.args[2]
        self.dispatch(dict(method="textDocument/didChange", params=dict(
            textDocument=dict(uri="u", version=3),
            contentChanges=[
                dict(range=dict(start=dict(line=0, character=27), end=dict(line=0, character=27)), text="e"),
                dict(range=dict(start=dict(line=0, character=28), end=dict(line=0, character=28)), text="r"),
            ],
        )))
        # Must NOT cancel or re-fire Roslyn while typing member prefix on same receiver!
        self.assertEqual(self.child.call_async.call_count, 1)
        cancelled = [c for c in self.child.notify.call_args_list if c.args[0] == "$/cancelRequest"]
        self.assertEqual(cancelled, [])
        callback(dict(result=[dict(label="perObjectData", kind=10)]))
        self.dispatch(dict(id=7, method="textDocument/completion", params=dict(
            textDocument=dict(uri="u"), position=dict(line=0, character=29), context=dict(triggerKind=1),
        )))
        self.proxy._pool.shutdown()
        self.assertEqual(self.child.call_async.call_count, 1)
        self.assertEqual(self.reply.call_args.args[1]["result"]["items"][0]["label"], "perObjectData")

    def test_global_batched_typing_plans_prefetch(self):
        self.proxy.completion_enhancer.snippets = True
        self.proxy.docs.did_open(dict(textDocument=dict(uri="u", version=1, text="            r")))
        self.dispatch(dict(method="textDocument/didChange", params=dict(
            textDocument=dict(uri="u", version=2),
            contentChanges=[
                dict(range=dict(start=dict(line=0, character=13), end=dict(line=0, character=13)), text="e"),
                dict(range=dict(start=dict(line=0, character=14), end=dict(line=0, character=14)), text="n"),
            ],
        )))
        self.assertIsNotNone(self.proxy._completion_due)
        self.assertEqual(self.proxy._completion_due[1], ("u", 2, 0, 15, 1))
        self.proxy._start_prefetch()
        self.assertEqual(self.child.call_async.call_count, 1)
        self.assertEqual(self.child.call_async.call_args.args[1]["position"], dict(line=0, character=15))

    def test_atomic_save_watched_file_does_not_reload_server(self):
        existing = self.proxy.root / "Assets" / "A.cs"
        existing.write_text("class A {}\n", encoding="utf-8")
        uri = existing.as_uri()
        self.proxy.docs.did_open(dict(textDocument=dict(uri=uri, version=1, text="class A {}\n")))
        self.proxy._reload_from_disk = Mock()
        # Winc atomic save emits FileChangeType.Created (1) for an existing tracked .cs file.
        self.dispatch(dict(method="workspace/didChangeWatchedFiles", params=dict(
            changes=[dict(uri=uri, type=1)],
        )))
        self.proxy._reload_from_disk.assert_not_called()
        # Already open in docs -> don't even forward redundant watched event to csharp-ls.
        watched_notifies = [c for c in self.child.notify.call_args_list if c.args[0] == "workspace/didChangeWatchedFiles"]
        self.assertEqual(watched_notifies, [])
        # Genuinely brand-new .cs file not in workspace MUST still trigger reload.
        new_uri = (self.proxy.root / "Assets" / "BrandNew.cs").as_uri()
        self.dispatch(dict(method="workspace/didChangeWatchedFiles", params=dict(
            changes=[dict(uri=new_uri, type=1)],
        )))
        self.proxy._reload_from_disk.assert_called_once()

    def test_decor_requests_defer_during_typing_and_cancel_cleanly(self):
        with patch("proxy.time.monotonic", return_value=10.0) as now:
            self.dispatch(dict(method="textDocument/didChange", params={}))
            now.return_value = 10.07
            self.dispatch(dict(id=11, method="textDocument/semanticTokens/range", params={}))
            self.dispatch(dict(id=12, method="textDocument/inlayHint", params={}))
            self.assertEqual(self.child.call_async.call_count, 0)
            self.assertEqual(set(self.proxy._deferred_decor), {11, 12})
            # Client cancels semanticTokens/range when typing continues -> local -32800, never hits csharp-ls.
            self.dispatch(dict(method="$/cancelRequest", params={"id": 11}))
            self.reply.assert_called_once_with(11, {"error": {"code": -32800, "message": "Request cancelled"}})
            self.assertEqual(set(self.proxy._deferred_decor), {12})
            # Quiet period passes -> remaining decorative request flushes normally.
            now.return_value = 10.30
            self.proxy._flush_decor()
            self.assertEqual(self.child.call_async.call_count, 1)
            self.assertEqual(self.child.call_async.call_args.args[0], "textDocument/inlayHint")

    def test_resolve_cache_avoids_duplicate_tab_accept_roundtrip(self):
        self.proxy.generation = 1
        item = dict(label="renderingData", kind=6, data="uuid-123")
        self.dispatch(dict(id=20, method="completionItem/resolve", params=item))
        self.assertEqual(self.child.call_async.call_count, 1)
        cb = self.child.call_async.call_args.args[2]
        resolved = dict(item, detail="RenderingData")
        cb(dict(result=resolved))
        self.proxy._pool.shutdown()
        # Second resolve (Winc Tab-accept) hits cache synchronously without touching csharp-ls!
        self.dispatch(dict(id=21, method="completionItem/resolve", params=item))
        self.assertEqual(self.child.call_async.call_count, 1)
        self.reply.assert_called_with(21, {"result": resolved})

    def ranked(self, text, items):
        lines = text.splitlines()
        result = self.proxy.completion_enhancer.enhance(
            items, doc_text=text, line=len(lines)-1, character=len(lines[-1]))
        return sorted(result["items"], key=lambda it: it["sortText"])

    def test_casts_follow_methods_and_do_not_remove_real_properties(self):
        items = [{"label": label, "kind": kind} for label, kind in
                 [("int", 10), ("ToString", 2), ("HasFlag", 2), ("Value", 10), ("@byte", 10)]]
        ranked = self.ranked("flags.", items)
        self.assertEqual([it["label"] for it in ranked], ["@byte", "Value", "HasFlag", "ToString", "int"])

    def test_keywords_file_types_and_prefix_order(self):
        items = [{"label": name, "kind": 7} for name in ("Renderer2DData", "Renderer", "Random", "RenderingData")]
        items.append({"label": "return", "kind": 14})
        ranked = self.ranked("RenderingData data; // Random\nr", items)
        self.assertEqual([it["label"] for it in ranked], ["return", "RenderingData", "Random", "Renderer", "Renderer2DData"])
        items.extend({"label": f"Render{i}", "kind": 7} for i in range(130))
        keyword = self.ranked("ren", items)[0]
        self.assertEqual(keyword["label"], "return")
        self.assertTrue(keyword["filterText"].startswith("ren"))
        self.assertNotIn("filterText", items[4])


if __name__ == "__main__":
    unittest.main()
