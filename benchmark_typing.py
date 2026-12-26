"""Replay Winc incremental typing against MMD4Unity. No on-disk edits."""
import argparse
from pathlib import Path
from statistics import median
from time import monotonic, sleep

from benchmark import read, send
from verify_phase2 import LspClient


def run(root, rounds):
    with LspClient(root, "auto", snippets=True) as c:
        doc, lines, _ = c.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        row = next(i for i, s in enumerate(lines) if "opaquePass.Setup(" in s)
        c.call("textDocument/hover", textDocument=doc, position=dict(line=row, character=14))
        version = 1
        def pos(col):
            return dict(line=row, character=col)

        def change(start, end, text):
            nonlocal version
            version += 1
            c.notify("textDocument/didChange", textDocument=dict(**doc, version=version),
                     contentChanges=[dict(range=dict(start=pos(start), end=pos(end)), text=text)])

        change(0, 0, "            \n")
        col = 12
        probes = [("", "ren", "renderingData"), ("renderingData", ".", "perObjectData"),
                  ("renderingData", ".per", "perObjectData"),
                  ("renderingData.perObjectData", ".", "HasFlag"),
                  ("renderingData.perObjectData", ".hasf", "HasFlag")]
        samples = {base + keys: [] for base, keys, _ in probes}
        labels = {}
        for i in range(rounds + 1):
            for base, keys, expected in probes:
                change(12, col, base)
                col = 12 + len(base)
                for key in keys:
                    sleep(.020)
                    t = monotonic()
                    change(col, col, key)
                    col += 1
                sleep(.120)
                ctx = dict(triggerKind=2, triggerCharacter=".") if keys == "." else dict(triggerKind=1)
                result, ms = c.call("textDocument/completion", textDocument=doc, position=pos(col), context=ctx)
                total = round(1000 * (monotonic() - t), 1)
                items = {it["label"]: it for it in result["items"]}
                assert expected in items
                if expected == "HasFlag":
                    assert items[expected]["insertText"] == "HasFlag($0)"
                    assert items["hasLightData"]["textEdit"]["range"]["end"] == pos(col)
                if base:
                    assert not result["isIncomplete"]
                    assert labels.setdefault(base, set(items)) == set(items)
                samples[base + keys].append((ms, total))
        for key, pairs in samples.items():
            rpc, total = zip(*pairs[1:])
            print(f"{key:34} first={pairs[0][1]:6.1f} ms  warm RPC median={median(rpc):6.1f} ms  "
                  f"last edit to reply median={median(total):6.1f} ms max={max(total):6.1f} ms  samples={total}")
        print("Member counts with templates:", {k: len(v) for k, v in labels.items()})


def run_winc_contention(root, rounds):
    """Faithfully replay Winc 0.3.1030 real traffic: atomic save, batched didChange, +70ms semanticTokens/range, Tab resolve."""
    with LspClient(root, "auto", snippets=True) as c:
        doc, lines, _ = c.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        row = next(i for i, s in enumerate(lines) if "opaquePass.Setup(" in s)
        c.call("textDocument/hover", textDocument=doc, position=dict(line=row, character=14))
        # Give background warmup a brief moment like a user pausing before typing.
        sleep(0.25)
        version = 1

        def pos(col):
            return dict(line=row, character=col)

        def change_batch(edits):
            nonlocal version
            version += 1
            c.notify(
                "textDocument/didChange",
                textDocument=dict(**doc, version=version),
                contentChanges=[
                    dict(range=dict(start=pos(s), end=pos(e)), text=txt) for s, e, txt in edits
                ],
            )

        def send_req(method, params):
            req_id = next(c._seq)
            send(c.proc.stdin, method=method, id=req_id, params=params)
            return req_id

        def wait_all(req_ids):
            pending = set(req_ids)
            got = {}
            while pending:
                msg = read(c.proc.stdout)
                if "method" in msg:
                    if "id" in msg:
                        items = msg.get("params", {}).get("items", [])
                        val = [{} for _ in items] if msg["method"] == "workspace/configuration" else None
                        send(c.proc.stdin, id=msg["id"], result=val)
                    continue
                rid = msg.get("id")
                if rid in pending:
                    pending.remove(rid)
                    got[rid] = (msg, monotonic())
            return got

        change_batch([(0, 0, "            \n")])
        col = 12

        # Simulate Winc auto-save (didSave + FileChangeType.Created=1 atomic rename) right before typing!
        c.notify("textDocument/didSave", textDocument=doc)
        sleep(0.115)
        c.notify("workspace/didChangeWatchedFiles", changes=[dict(uri=doc["uri"], type=1)])
        sleep(0.05)

        sem_range = dict(
            textDocument=doc,
            range=dict(start=dict(line=max(0, row - 20), character=0), end=dict(line=row + 30, character=0)),
        )
        # Batched keystrokes mirroring .local/events.log: r + en, .p + er, .h + as + f
        scenarios = [
            ("post-save ren (batched)", "", ["r", "en"], "renderingData"),
            ("renderingData.per (batched)", "renderingData", [".p", "er"], "perObjectData"),
            ("perObjectData.hasf (batched)", "renderingData.perObjectData", [".h", "as", "f"], "HasFlag"),
        ]
        samples = {name: [] for name, _, _, _ in scenarios}
        resolve_ms_pair = None
        for r_idx in range(rounds + 1):
            for name, base, chunks, expected in scenarios:
                if col != 12 or base:
                    change_batch([(12, col, base)])
                    col = 12 + len(base)
                for chunk in chunks:
                    sleep(0.025)
                    t = monotonic()
                    edits = []
                    for ch in chunk:
                        edits.append((col, col, ch))
                        col += 1
                    change_batch(edits)
                # Winc fires semanticTokens/range at +70 ms (50 ms BEFORE completion at +120 ms!)
                sleep(0.070)
                sem_id = send_req("textDocument/semanticTokens/range", sem_range)
                sleep(0.050)
                t_rpc = monotonic()
                comp_id = send_req(
                    "textDocument/completion",
                    dict(textDocument=doc, position=pos(col), context=dict(triggerKind=1)),
                )
                got = wait_all([sem_id, comp_id])
                comp_msg, t_comp = got[comp_id]
                sem_msg, _ = got[sem_id]
                rpc_ms = round(1000 * (t_comp - t_rpc), 1)
                total_ms = round(1000 * (t_comp - t), 1)
                assert "error" not in sem_msg, f"semanticTokens/range errored: {sem_msg}"
                assert "error" not in comp_msg, f"completion errored: {comp_msg}"

                res = comp_msg["result"]
                items = {it["label"]: it for it in res["items"]}
                assert expected in items, f"missing {expected} in {name}"
                samples[name].append((rpc_ms, total_ms))

                if r_idx == 0 and expected == "renderingData" and resolve_ms_pair is None:
                    # Measure 1st resolve (popup doc) vs 2nd resolve (Tab accept duplicate)
                    item = items["renderingData"]
                    _, ms_first = c.call("completionItem/resolve", **item)
                    _, ms_second = c.call("completionItem/resolve", **item)
                    resolve_ms_pair = (round(ms_first, 1), round(ms_second, 1))

        for name, pairs in samples.items():
            rpc, total = zip(*pairs[1:])
            print(
                f"{name:34} first={pairs[0][1]:6.1f} ms (RPC {pairs[0][0]:5.1f})  "
                f"warm RPC median={median(rpc):5.1f} ms  "
                f"last edit to reply median={median(total):6.1f} ms max={max(total):6.1f} ms"
            )
        if resolve_ms_pair:
            print(f"completionItem/resolve duplicate: 1st={resolve_ms_pair[0]} ms -> 2nd(Tab)={resolve_ms_pair[1]} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--winc-contention", action="store_true")
    args = parser.parse_args()
    if args.winc_contention:
        run_winc_contention(args.root, args.rounds)
    else:
        run(args.root, args.rounds)
