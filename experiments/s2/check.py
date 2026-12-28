"""Recompute scores from the recorded traces. Validate samples, never time thresholds."""

import json
import math
from pathlib import Path
from statistics import median

root = Path(__file__).resolve().parents[2] / "results/shader-s2"


def read(name):
    return json.loads((root / name).read_text())


for project, count in [("MMD", 3), ("LRP", 5)]:
    base = read(project + "-guard.json")
    for run in ["s1", "replay/s1", "frame/s1", "native/native", "guard", "compose"]:
        folder, _, engine = run.rpartition("/")
        d = read(Path(folder) / (project + "-" + engine + ".json"))
        assert d["hashes"] == base["hashes"] and d["targets"] == base["targets"]
        assert len(d["states"]) == count
        jumps = [x for state in d["states"] for x in state["jump"].values()]
        assert all(
            x["ok"] == (s["valid"] and x["got"] == x["expected"])
            for s in d["states"]
            for x in s["jump"].values()
        )
        print(
            project,
            run,
            "entry",
            d["entry_hits"] == [d["entry_target"]],
            "fields",
            sum(s["fields_ok"] for s in d["states"]),
            "jumps",
            sum(x["ok"] for x in jumps),
            "rss",
            [round(sum(r) / 1024, 1) for r in d["rssKiB"] if r],
        )
        if engine == "compose":
            assert all(not s["valid"] for s in d["states"])
            continue
        for kind in ("hot", "switch", "edit"):
            rows = d[kind]
            assert len(rows) == 30
            values = sorted(r["wall"] for r in rows)
            print(
                " ",
                kind,
                sum(r["ok"] for r in rows),
                round(median(values), 3),
                round(values[math.ceil(0.95 * len(values)) - 1], 3),
            )
            if run in ("guard", "frame/s1"):
                assert all(r["ok"] and r.get("variant_ok", True) for r in rows)
        if run in ("guard", "frame/s1"):
            assert all(s["fields_ok"] for s in d["states"])
            assert all(x["ok"] for x in jumps)

assert [
    json.loads(x)["complete"] for x in (root / "frames.jsonl").read_text().splitlines()
] == [False, True]
for engine, rows in read("shared.json").items():
    print("shared", engine, [r["ok"] for r in rows])
    assert all(
        r["ok"]
        == (
            r["expected"] == r["got"]
            and sorted(r["fields"]) == ["baseField", "from" + r["caller"]]
        )
        for r in rows[:3]
    )
for project, rows in read("recovery.json").items():
    assert len(rows) == 9
    assert all(r["ok"] == (r["engine"] == "s1" or bool(r["token"])) for r in rows)
    print(project, "recovery", sum(r["ok"] for r in rows), "of", len(rows))
