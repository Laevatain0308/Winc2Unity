"""Score the S0 data against explicit per-variant expectations, not a UI simulator."""

import csv
import json
from ast import literal_eval
from pathlib import Path
from statistics import median

DATA = Path(__file__).resolve().parents[1] / "results/shader-s0"
ALPHA, PARALLAX = "_ALPHATEST_ON", "_PARALLAXMAP"


def score(rows):
    scores = {
        "completion": 0,
        "definition": 0,
        "hover": 0,
        "diagnostic": 0,
        "declaration": 0,
    }
    for d in rows:
        mmd = d["project"] == "MMD4Unity"
        enabled = ALPHA in d["flags"]
        members = {"positionOS" if mmd else "positionCS"}
        if enabled:
            members.add("uv")
            if not mmd and PARALLAX in d["flags"]:
                members.add("viewDirTS")
        scores["completion"] += set(d["first"]) == members == set(d["settled"])
        line = 328 if mmd else 28
        targets = literal_eval(d["definition"]) or []
        filename = "/MmdCommon.hlsl" if mmd else "/DepthOnlyPass.hlsl"
        scores["definition"] += (
            (
                len(targets) == 1
                and targets[0]
                .get("targetUri", targets[0].get("uri", ""))
                .endswith(filename)
                and targets[0].get("targetSelectionRange", targets[0].get("range"))[
                    "start"
                ]["line"]
                == line - 1
            )
            if enabled
            else not targets
        )
        scores["hover"] += "float2" in d["hover"] if enabled else d["hover"] == "None"
        fault = enabled and d["mode"] == "broken"
        scores["diagnostic"] += d["errors"] == int(fault) and (
            not fault
            or any(
                n == (356 if mmd else 46) and "s0Missing" in message
                for n, message in d["examples"]
            )
        )
        scores["declaration"] += [line, "property" if enabled else "comment"] in d["uv"]
    return scores


if __name__ == "__main__":
    for file in ("own-pass", "own-broken", "stock", "sense-fast-pass"):
        data = [
            json.loads(line)
            for line in (DATA / (file + ".jsonl")).read_text().splitlines()
        ]
        for mode in sorted({d["mode"] for d in data}):
            rows = [d for d in data if d["mode"] == mode]
            assert len(rows) == 8
            print(
                file,
                mode,
                score(rows),
                "warm ms",
                round(median(v for d in rows for v in d["warm"]), 2),
                "switch ms",
                round(median(d["ms"] for d in rows), 2),
            )
    with (DATA / "rust.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 80
    for d in rows:
        expected = d["broken"] == "true" and int(d["flags"]) & 1 == 1
        assert (
            int(d["errors"]) == int(expected)
            and (d["expected_member_error"] == "true") == expected
        )
    for project in sorted({r["project"] for r in rows}):
        for broken in ("false", "true"):
            values = [
                int(d["us"])
                for d in rows
                if d["project"] == project and d["broken"] == broken
            ]
            print(
                project,
                "broken",
                broken,
                len(values),
                "median ms",
                median(values) / 1000,
            )
